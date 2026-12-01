"""
Planning hierarchy: which cells a scope covers, and roll-ups back up every level.

The optimizer works on CELLS, the lowest planning grain:
    region x customer x product x distributor   (x quarter for the values)

Each dimension has roll-up levels (leaf first). A scope can name members at ANY level of any dimension:

    dimension    levels (leaf -> top)                       scope fields
    ---------    ---------------------------------------   ------------------------------------------
    product      product -> brand -> family -> business_unit   product_keys, brands, families, business_units
    customer     customer -> gtm_group                         customer_keys, gtm_groups
    region       region -> mega_region                         region_keys, mega_regions
    partner      partner (distributor) -> partner_tier         partner_keys, partner_tiers

Matching rule: OR within a dimension's fields, AND across dimensions; an empty scope = every cell.
Example: {brands: [Ryzen 7], regions: [EMEA]} = every Ryzen 7 cell in EMEA, for every customer and distributor.

There is one resolver for every level, so "BU", "brand", "customer" and "distributor" scopes all use the same code
path: resolve the scope to cells, constrain or report those cells, aggregate back up.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

# scope field -> (cell column, value type)
SCOPE_FIELDS: dict[str, tuple[str, str]] = {
    "region_keys": ("region_key", "key"), "mega_regions": ("mega_region", "name"),
    "customer_keys": ("customer_key", "key"), "gtm_groups": ("gtm_group", "name"),
    "product_keys": ("product_key", "key"), "brands": ("brand", "name"), "families": ("family", "name"),
    "business_units": ("business_unit", "name"),
    "partner_keys": ("partner_key", "key"), "partner_tiers": ("partner_tier", "name"),
}
DIMENSION_OF = {"region_keys": "region", "mega_regions": "region", "customer_keys": "customer",
                "gtm_groups": "customer", "product_keys": "product", "brands": "product", "families": "product",
                "business_units": "product", "partner_keys": "partner", "partner_tiers": "partner"}

# Roll-up chains (leaf -> top) used for reporting and reconciliation; (column, name column)
ROLLUPS: dict[str, list[tuple[str, str]]] = {
    "product": [("product_key", "product_name"), ("brand", "brand"), ("family", "family"),
                ("business_unit", "business_unit")],
    "customer": [("customer_key", "customer_name"), ("gtm_group", "gtm_group")],
    "region": [("region_key", "region_name"), ("mega_region", "mega_region")],
    "partner": [("partner_key", "partner_name"), ("partner_tier", "partner_tier")],
}
CELL_KEY = ["region_key", "customer_key", "product_key", "partner_key"]


class ScopeError(ValueError):
    """A scope names a member that does not exist in the planning data."""


@dataclass
class Hierarchy:
    """Cell attributes: one row per cell with every level of every dimension."""
    cells: pd.DataFrame          # index 0..n-1; CELL_KEY columns + attribute and name columns

    def mask(self, scope: dict | None) -> pd.Series:
        """Boolean Series over cells: True where the cell is inside the scope."""
        m = pd.Series(True, index=self.cells.index)
        if not scope:
            return m
        by_dim: dict[str, pd.Series] = {}
        for field, values in scope.items():
            if field not in SCOPE_FIELDS or not values:
                continue
            col, kind = SCOPE_FIELDS[field]
            if kind == "key":
                wanted = {int(v) for v in values}
                hit = self.cells[col].isin(wanted)
            else:
                wanted = {str(v).lower() for v in values}
                hit = self.cells[col].str.lower().isin(wanted)
            missing = wanted - (set(self.cells[col]) if kind == "key" else set(self.cells[col].str.lower()))
            if missing:
                raise ScopeError(f"{field}: no planning data for {sorted(missing)}")
            dim = DIMENSION_OF[field]
            by_dim[dim] = by_dim[dim] | hit if dim in by_dim else hit      # OR within a dimension
        for hit in by_dim.values():
            m &= hit                                                       # AND across dimensions
        return m

    def cells_in(self, scope: dict | None) -> list[int]:
        return list(self.cells.index[self.mask(scope)])

    def label(self, scope: dict | None) -> str:
        if not scope:
            return "AMD total"
        if scope.get("label"):
            return scope["label"]
        names = {"region_keys": "region_name", "customer_keys": "customer_name", "product_keys": "product_name",
                 "partner_keys": "partner_name"}
        parts = []
        for field, values in scope.items():
            if field not in SCOPE_FIELDS or not values:
                continue
            if field in names:
                col, name = SCOPE_FIELDS[field][0], names[field]
                lookup = dict(zip(self.cells[col], self.cells[name]))
                parts.append(", ".join(str(lookup.get(int(v), v)) for v in values))
            else:
                parts.append(", ".join(map(str, values)))
        return " / ".join(parts) or "AMD total"

    def rollup(self, values: pd.DataFrame, level: str, metrics: list[str]) -> pd.DataFrame:
        """Sum cell-level `values` (indexed by cell id, one column per metric) to one hierarchy level."""
        col, name = next(c for chain in ROLLUPS.values() for c in chain if c[0] == level)
        frame = values[metrics].join(self.cells[[col, name]] if col != name else self.cells[[col]])
        group = [col, name] if col != name else [col]
        return frame.groupby(group, sort=True)[metrics].sum().reset_index()

    def reconcile(self, values: pd.DataFrame, metrics: list[str], tol: float = 0.5) -> list[str]:
        """Checks that every parent level equals the sum of its children, for every roll-up chain.
        Returns a list of problems (empty = all levels reconcile)."""
        problems = []
        total = values[metrics].sum()
        for dim, chain in ROLLUPS.items():
            for (child, _), (parent, _) in zip(chain, chain[1:]):
                frame = values[metrics].join(self.cells[[child, parent]])
                kids = frame.groupby([parent, child])[metrics].sum().groupby(level=0).sum()
                direct = frame.groupby(parent)[metrics].sum()
                diff = (kids - direct).abs().max().max()
                if diff > tol:
                    problems.append(f"{dim}: {child} does not add up to {parent} (max diff {diff:,.2f})")
            top = values[metrics].join(self.cells[[chain[-1][0]]]).groupby(chain[-1][0])[metrics].sum().sum()
            if ((top - total).abs() > tol).any():
                problems.append(f"{dim}: top level does not add up to the total")
        return problems


def build_hierarchy(cell_keys: pd.DataFrame, dims: dict[str, pd.DataFrame]) -> Hierarchy:
    """cell_keys: DataFrame with CELL_KEY columns (one row per cell). dims: DIM_* tables as DataFrames."""
    reg = dims["region"][["region_key", "region_name", "mega_region"]]
    cus = dims["customer"][["customer_key", "customer_name", "gtm_group"]]
    prd = dims["product"][["product_key", "product_name", "brand", "product_family", "business_unit"]].rename(
        columns={"product_family": "family"})
    par = dims["partner"][["partner_key", "partner_name", "partner_tier", "partner_region_key"]]
    cells = (cell_keys[CELL_KEY].drop_duplicates().sort_values(CELL_KEY).reset_index(drop=True)
             .merge(reg, on="region_key", how="left").merge(cus, on="customer_key", how="left")
             .merge(prd, on="product_key", how="left").merge(par, on="partner_key", how="left"))
    unknown = cells[cells[["region_name", "customer_name", "product_name", "partner_name"]].isna().any(axis=1)]
    if len(unknown):
        raise ScopeError(f"{len(unknown)} cells reference unknown dimension keys, e.g. "
                         f"{unknown[CELL_KEY].iloc[0].tolist()}")
    wrong_region = cells[cells["partner_region_key"].astype(int) != cells["region_key"]]
    if len(wrong_region):
        raise ScopeError(f"{len(wrong_region)} cells have a distributor outside its own region")
    return Hierarchy(cells=cells.drop(columns=["partner_region_key"]))

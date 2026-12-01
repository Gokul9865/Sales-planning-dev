"""Milestone 1: planning dataset and hierarchy resolver."""
import pytest

from sales_optimizer.data.hierarchy import ScopeError
from sales_optimizer.data.loader import DataError, load_planning_data

METRICS = ["SI_QTY", "ST_QTY", "SI_REVENUE", "EOH"]


def cell_totals(data):
    return data.frame.groupby(level="cell")[METRICS].sum()


def test_grain_is_region_customer_product_distributor(data):
    cells = data.hierarchy.cells
    assert not cells.duplicated(["region_key", "customer_key", "product_key", "partner_key"]).any()
    assert len(data.frame) == data.n_cells * len(data.horizon)            # every cell has the full horizon
    assert (cells["partner_key"] > 0).all() and (cells["product_key"] > 0).all()


def test_every_level_reconciles_to_its_parent(data):
    assert data.hierarchy.reconcile(cell_totals(data), METRICS) == []


def test_scope_at_any_level(data):
    h = data.hierarchy
    n = data.n_cells
    assert len(h.cells_in(None)) == len(h.cells_in({"business_units": ["Client"]})) == n
    dell = set(h.cells_in({"customer_keys": [103]}))
    assert dell and all(h.cells.loc[i, "customer_name"] == "Dell" for i in dell)
    # AND across dimensions, OR within one
    r7_emea = set(h.cells_in({"brands": ["Ryzen 7"], "region_keys": [3]}))
    assert r7_emea == set(h.cells_in({"brands": ["ryzen 7"]})) & set(h.cells_in({"region_keys": [3]}))
    both = set(h.cells_in({"customer_keys": [101, 103]}))
    assert both == set(h.cells_in({"customer_keys": [101]})) | dell
    # higher levels contain their children
    assert set(h.cells_in({"brands": ["Ryzen AI 9"]})) <= set(h.cells_in({"families": ["Ryzen AI Mobile"]}))
    assert set(h.cells_in({"region_keys": [4]})) <= set(h.cells_in({"mega_regions": ["Asia Pacific"]}))
    tier2 = h.cells.loc[h.cells_in({"partner_tiers": ["Tier 2"]})]
    assert set(tier2["customer_name"]) <= {"Asus", "Acer", "MSI"}          # Tier 2 serves the smaller OEMs only


def test_unknown_members_are_reported_not_ignored(data):
    with pytest.raises(ScopeError, match="201"):
        data.hierarchy.mask({"customer_keys": [201]})                     # old Distribution customer
    with pytest.raises(ScopeError):
        data.hierarchy.mask({"brands": ["Product B"]})


def test_distributor_holds_inventory_that_rolls_forward(data):
    f = data.frame
    assert ((f["BOH"] + f["SI_QTY"] - f["ST_QTY"] - f["EOH"]).abs() < 0.5).all()
    assert (f[["SI_QTY", "ST_QTY", "BOH", "EOH"]] >= 0).all().all()


def test_launch_product_has_no_volume_before_launch(data):
    launch = data.frame[data.frame["product_key"] == 1013]
    by_q = launch.groupby(level="quarter_key")["available"].sum()
    assert by_q[202701] == 0 and by_q[202702] > 0


def test_unknown_horizon_is_rejected(source):
    with pytest.raises(DataError):
        load_planning_data(source, 2, [203001])

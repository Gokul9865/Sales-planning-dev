import os
from pathlib import Path

import pytest

from sales_optimizer.data.loader import CsvSource, load_planning_data

ROOT = Path(__file__).resolve().parents[2]
FY27 = [202701, 202702, 202703, 202704]


@pytest.fixture(scope="session")
def source():
    """Seed CSVs (synthetic). Override with SALES_OPTIMIZER_TEST_DATA=<folder> to test staged data."""
    return CsvSource(os.environ.get("SALES_OPTIMIZER_TEST_DATA") or ROOT / "synthetic_data")


@pytest.fixture(scope="session")
def data(source):
    return load_planning_data(source, 2, FY27)

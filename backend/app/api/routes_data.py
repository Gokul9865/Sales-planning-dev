"""
Data Explorer APIs (development / validation tool, read-only).

Table browsing is restricted to the known planning tables (whitelist from the
ORM metadata). Column names used for sorting/filtering are validated against
the table definition and values are bound parameters - no free-form SQL.
Pagination is server side (max 200 rows per page).
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import String, Text, func, inspect, select

from app.context.query_service import QueryError
from app.persistence.audit import audited_read
from app.persistence.db import get_engine, session_scope
from app.persistence.models import (Base, BaselineVersion, DimCustomer, DimFiscalQuarter, DimPartner, DimProduct,
                                    DimRegion, ScenarioExecutionLog, ScenarioMaster)

router = APIRouter(prefix="/api/data", tags=["data explorer"])
TABLES = {t.name: t for t in Base.metadata.sorted_tables}
TABLE_GROUPS = {
    "Dimensions": ["DIM_FISCAL_QUARTER", "DIM_REGION", "DIM_CUSTOMER", "DIM_PRODUCT", "DIM_PARTNER", "METRIC_CATALOG"],
    "Baseline": ["BASELINE_VERSION", "FACT_BASELINE_PLANNING"],
    "Scenarios": ["SCENARIO_MASTER", "SCENARIO_PARAMETERS", "SCENARIO_EXECUTION_LOG", "ALLOCATION_WEIGHT",
                  "CUSTOMER_PERFORMANCE_WEIGHT"],
    "Results": ["FACT_SCENARIO_RESULT"],
    "Orchestrator": ["PLANNING_SESSION", "CHAT_MESSAGE", "QUERY_AUDIT_LOG"],
}


# Two lines per table: (1) what one row is, (2) what it is used for.
TABLE_DESCRIPTIONS = {
    "DIM_FISCAL_QUARTER": ("One row per fiscal quarter, e.g. FY27 Q1 (key 202701), with the number of weeks.",
                           "Used to pick the 4 quarters the optimizer plans and the 6 quarters shown on the dashboard."),
    "DIM_REGION": ("One row per sales region: North America, EMEA, APeJ, Greater China, Japan, India, Latin America.",
                   "Every plan number is split by region; scenarios can target or exclude a region."),
    "DIM_CUSTOMER": ("One row per customer account the plan is for (HP, Lenovo, Dell, Asus, Acer, MSI) with its segment.",
                     "Segments (GTM group) are MNC and Component; rules can target a customer, e.g. 'Dell +50K'."),
    "DIM_PRODUCT": ("One row per product (SKU) with its brand, family and BU, e.g. Ryzen 7 M760 -> Ryzen 7 -> Ryzen Mobile.",
                    "Lets rules and reports work at product, brand or family level; includes the FY27 launch SKU."),
    "DIM_PARTNER": ("One row per distributor (17, synthetic names) with its region and tier (Tier 1 / Tier 2).",
                    "AMD ships to distributors (SI); they hold the inventory and sell to retailers (ST)."),
    "METRIC_CATALOG": ("One row per metric: SI (AMD to distributor), ST (distributor to retailers), SO (retailers to end customers), "
                       "revenue, inventory, GM%, funding.",
                       "Defines each metric's unit and how it adds up (sum, first / last quarter, or recalculated ratio)."),
    "BASELINE_VERSION": ("One row per baseline snapshot (forecast version) with its date and status.",
                         "The ACTIVE baseline of a year is the starting point of every new scenario."),
    "FACT_BASELINE_PLANNING": ("The baseline numbers: one value per quarter, region, customer, product, distributor and metric.",
                               "Read-only reference: scenarios are compared with it and percentage rules are calculated "
                               "from it."),
    "SCENARIO_MASTER": ("One row per scenario: name, type, status (DRAFT, READY, COMPLETED, APPROVED) and version.",
                        "Shows which scenario it was created from; the scenario list and cards are built from it."),
    "SCENARIO_PARAMETERS": ("The inputs of a scenario: year, scope, objective, targets and rules - one full set per version.",
                            "This is exactly what is sent to the optimizer; old versions are kept for traceability."),
    "SCENARIO_EXECUTION_LOG": ("One row per optimizer run: scenario version, status, error message and timings.",
                               "Links each result to the exact inputs and to the saved request / response files."),
    "FACT_SCENARIO_RESULT": ("The optimizer output: one value per quarter, region, customer, product, distributor and metric of a run.",
                             "Each row also holds the reference value (baseline or starting point) and the difference."),
    "ALLOCATION_WEIGHT": ("Business-editable weights: a slice (customer, brand, distributor tier ...) and its weight.",
                          "Weight above 1 makes the optimizer change it less, below 1 more; inactive rows are examples."),
    "CUSTOMER_PERFORMANCE_WEIGHT": ("One row per customer and region: past sell-through growth, sell-through rate, "
                                    "weeks of inventory and the resulting score (around 1).",
                                    "Used when a scenario spreads volume weighted by past performance; override_score "
                                    "lets the business replace a score."),
    "PLANNING_SESSION": ("One row per chat: user, active scenario, current step and the question waiting for an answer.",
                         "Lets a conversation continue where it stopped, even after a restart."),
    "CHAT_MESSAGE": ("One row per chat message, from the user or the assistant.",
                     "Keeps the conversation history with the cards and the agents that answered."),
    "QUERY_AUDIT_LOG": ("One row per read of planning data: which query, which tables, how many rows, how long.",
                        "Shows who looked at which data and when (audit and performance)."),
}

def _table(name: str):
    t = TABLES.get(name.upper())
    if t is None:
        raise HTTPException(404, f"Unknown table {name}")
    return t


def _count(db, table) -> int:
    return db.execute(select(func.count()).select_from(table)).scalar()


@router.get("/tables", summary="Planning tables with row counts and descriptions")
def tables():
    with session_scope() as db:
        out = []
        for group, names in TABLE_GROUPS.items():
            for n in names:
                out.append({"table": n, "group": group, "rows": _count(db, TABLES[n]), "columns": len(TABLES[n].columns),
                            "description": " ".join(TABLE_DESCRIPTIONS.get(n, ())),
                            "description_lines": list(TABLE_DESCRIPTIONS.get(n, ()))})
        return out


@router.get("/tables/{table_name}/metadata", summary="Columns, keys and indexes of a table", responses={404: {"description": "Unknown table"}})
def table_metadata(table_name: str):
    t = _table(table_name)
    fks = {}
    for fk in t.foreign_keys:
        fks.setdefault(fk.parent.name, []).append(f"{fk.column.table.name}.{fk.column.name}")
    with session_scope() as db:
        rows = _count(db, t)
    return {"table": t.name, "rows": rows, "description": " ".join(TABLE_DESCRIPTIONS.get(t.name, ())),
            "description_lines": list(TABLE_DESCRIPTIONS.get(t.name, ())),
            "columns": [{"name": c.name, "type": str(c.type), "nullable": c.nullable, "primary_key": c.primary_key,
                         "foreign_keys": fks.get(c.name, [])} for c in t.columns],
            "indexes": [{"name": i.name, "columns": [c.name for c in i.columns]} for i in t.indexes]}


@router.get("/tables/{table_name}/records", summary="Browse a table (paged, max 200 rows)", responses={404: {"description": "Unknown table"}, 422: {"description": "Unknown column or bad value"}})
def table_records(table_name: str, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                  sort: str | None = None, order: str = Query("asc", pattern="^(asc|desc)$"),
                  filter_column: str | None = None, filter_value: str | None = None):
    t = _table(table_name)
    stmt = select(t)
    count_stmt = select(func.count()).select_from(t)
    if filter_column and filter_value not in (None, ""):
        col = t.columns.get(filter_column)
        if col is None:
            raise HTTPException(422, f"Unknown column {filter_column}")
        if isinstance(col.type, (String, Text)):
            cond = col.ilike(f"%{filter_value}%")
        else:
            try:
                cond = col == (float(filter_value) if "." in filter_value else int(filter_value))
            except ValueError:
                raise HTTPException(422, f"{filter_column} expects a number")
        stmt, count_stmt = stmt.where(cond), count_stmt.where(cond)
    if sort:
        col = t.columns.get(sort)
        if col is None:
            raise HTTPException(422, f"Unknown column {sort}")
        stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
    else:
        stmt = stmt.order_by(*t.primary_key.columns)
    stmt = stmt.limit(page_size).offset((page - 1) * page_size)
    with audited_read("explorer_browse", t.name, {"page": page, "page_size": page_size, "sort": sort,
                                                  "filter_column": filter_column, "filter_value": filter_value}) as a, \
            get_engine().connect() as conn:
        total = conn.execute(count_stmt).scalar()
        rows = [dict(r._mapping) for r in conn.execute(stmt)]
        a.rows = len(rows)
    return {"table": t.name, "page": page, "page_size": page_size, "total": total, "rows": rows}


@router.get("/summary", summary="Database summary")
def summary(request: Request):
    meta = request.app.state.services.meta()
    with session_scope() as db:
        counts = {n: _count(db, t) for n, t in TABLES.items()}
        exec_status = dict(db.execute(select(ScenarioExecutionLog.execution_status, func.count())
                                      .group_by(ScenarioExecutionLog.execution_status)).all())
        scen_status = dict(db.execute(select(ScenarioMaster.scenario_status, func.count())
                                      .group_by(ScenarioMaster.scenario_status)).all())
    return {"tables": len(TABLES), "total_records": sum(counts.values()), "records_by_table": counts,
            "fiscal_quarters": [q["name"] for q in meta.quarters], "regions": len(meta.regions),
            "customers": len(meta.customers), "products": len(meta.products), "brands": len(meta.brands),
            "baseline_versions": len(meta.baselines), "scenarios": counts["SCENARIO_MASTER"],
            "executions": counts["SCENARIO_EXECUTION_LOG"], "execution_status": exec_status,
            "scenario_status": scen_status, "synthetic": True}


@router.get("/dimensions", summary="Quarters, regions, customers, products, partners, baselines")
def dimensions():
    def rows(model):
        with session_scope() as db:
            return [{c.name: getattr(r, c.key) for c in r.__table__.columns} for r in db.scalars(select(model))]
    return {"fiscal_quarters": rows(DimFiscalQuarter), "regions": rows(DimRegion), "customers": rows(DimCustomer),
            "products": rows(DimProduct), "partners": rows(DimPartner), "baseline_versions": rows(BaselineVersion)}


def _ints(v: str | None):
    return [int(x) for x in v.split(",") if x.strip()] if v else None


@router.get("/baseline", summary="Baseline metrics, grouped and filtered")
def baseline(request: Request, baseline_version_id: int | None = None, group_by: str = "quarter",
             quarters: str | None = None, fiscal_year: str | None = None, region_keys: str | None = None,
             customer_keys: str | None = None, product_keys: str | None = None, brands: str | None = None):
    params = {"baseline_version_id": baseline_version_id, "group_by": group_by, "quarters": _ints(quarters),
              "fiscal_year": fiscal_year, "region_keys": _ints(region_keys), "customer_keys": _ints(customer_keys),
              "product_keys": _ints(product_keys), "brands": brands.split(",") if brands else None}
    try:
        return request.app.state.services.query.run("baseline_metrics", {k: v for k, v in params.items() if v}).as_context()
    except QueryError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/scenarios", summary="Scenarios and all runs")
def scenarios(request: Request):
    with session_scope() as db:
        rows = request.app.state.services.scenarios.list(db)
        execs = [{c.name: getattr(r, c.key) for c in r.__table__.columns}
                 for r in db.scalars(select(ScenarioExecutionLog).order_by(ScenarioExecutionLog.execution_id))]
    return {"scenarios": rows, "executions": execs}


@router.get("/results", summary="Run results, grouped and filtered")
def results(request: Request, execution_id: int | None = None, scenario_id: int | None = None,
            group_by: str = "region", quarters: str | None = None, region_keys: str | None = None,
            customer_keys: str | None = None, product_keys: str | None = None):
    if not execution_id and not scenario_id:
        raise HTTPException(422, "execution_id or scenario_id is required")
    params = {"execution_id": execution_id, "scenario_id": scenario_id, "group_by": group_by,
              "quarters": _ints(quarters), "region_keys": _ints(region_keys), "customer_keys": _ints(customer_keys),
              "product_keys": _ints(product_keys)}
    try:
        return request.app.state.services.query.run("scenario_results", {k: v for k, v in params.items() if v}).as_context()
    except QueryError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/relationships", summary="Foreign-key graph")
def relationships():
    """Foreign-key graph for the explorer's relationship view."""
    out = []
    for t in Base.metadata.sorted_tables:
        for fk in t.foreign_keys:
            out.append({"from_table": t.name, "from_column": fk.parent.name,
                        "to_table": fk.column.table.name, "to_column": fk.column.name})
    return out


__all__ = ["router", "inspect"]

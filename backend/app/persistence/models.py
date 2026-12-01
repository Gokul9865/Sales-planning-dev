"""
SQLAlchemy ORM models.

The first 13 tables mirror the synthetic CSVs one-to-one (same table and column
names) so the schema can move to Azure SQL / Fabric by changing DATABASE_URL.
Two tables are added for the orchestrator only:
  * CHAT_MESSAGE      - conversation history (kept separate from planning state)
  * QUERY_AUDIT_LOG   - audit trail of every planning-data read (approved templates and
                        internal reads such as the optimizer baseline load), with source tables
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (BigInteger, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer,
                        Numeric, String, Text, UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# BIGINT in production engines; INTEGER on SQLite so primary keys auto-increment.
BigId = BigInteger().with_variant(Integer, "sqlite")
Amount = Numeric(20, 4, asdecimal=False)


class Base(DeclarativeBase):
    pass


# ----------------------------------------------------------------------------- dimensions
class DimFiscalQuarter(Base):
    __tablename__ = "DIM_FISCAL_QUARTER"
    quarter_key: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    fiscal_year: Mapped[str] = mapped_column(String(10))
    fiscal_quarter: Mapped[str] = mapped_column(String(5))
    quarter_name: Mapped[str] = mapped_column(String(20))
    quarter_start_date: Mapped[date] = mapped_column(Date)
    quarter_end_date: Mapped[date] = mapped_column(Date)
    quarter_sequence: Mapped[int] = mapped_column(Integer)
    weeks_in_quarter: Mapped[int] = mapped_column(Integer)
    quarter_phase: Mapped[str] = mapped_column(String(20))
    is_planning_period: Mapped[int] = mapped_column(Integer)
    is_dashboard_period: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)


class DimRegion(Base):
    __tablename__ = "DIM_REGION"
    region_key: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    region_code: Mapped[str] = mapped_column(String(30), unique=True)
    region_name: Mapped[str] = mapped_column(String(100))
    subregion: Mapped[str | None] = mapped_column(String(100))
    territory: Mapped[str | None] = mapped_column(String(100))
    mega_region: Mapped[str | None] = mapped_column(String(100))
    super_region: Mapped[str | None] = mapped_column(String(100))
    parent_region_key: Mapped[int | None] = mapped_column(Integer, ForeignKey("DIM_REGION.region_key"))
    is_active: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)


class DimCustomer(Base):
    __tablename__ = "DIM_CUSTOMER"
    customer_key: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=False)
    customer_number: Mapped[str] = mapped_column(String(50))
    customer_name: Mapped[str] = mapped_column(String(200))
    customer_type: Mapped[str | None] = mapped_column(String(50))
    customer_category: Mapped[str | None] = mapped_column(String(50))
    customer_account_group: Mapped[str | None] = mapped_column(String(50))
    customer_classification: Mapped[str | None] = mapped_column(String(100))
    sales_organization: Mapped[str | None] = mapped_column(String(50))
    distribution_channel: Mapped[str | None] = mapped_column(String(50))
    gtm_group: Mapped[str | None] = mapped_column(String(100))
    # IDs of one account (several sold-to numbers) share a master; empty = the ID is its own master.
    # Performance scores are computed once per master (sales_optimizer/data/performance.py).
    master_customer_key: Mapped[int | None] = mapped_column(BigId, nullable=True)
    is_active: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)


class DimProduct(Base):
    __tablename__ = "DIM_PRODUCT"
    product_key: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=False)
    material_number: Mapped[str] = mapped_column(String(100))
    product_name: Mapped[str] = mapped_column(String(200))
    product_description: Mapped[str | None] = mapped_column(String(500))
    product_family: Mapped[str | None] = mapped_column(String(100))
    brand: Mapped[str | None] = mapped_column(String(100))
    product_type: Mapped[str | None] = mapped_column(String(100))
    business_unit: Mapped[str | None] = mapped_column(String(100))
    business_group: Mapped[str | None] = mapped_column(String(100))
    profit_center: Mapped[str | None] = mapped_column(String(100))
    is_active: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)


class DimPartner(Base):
    __tablename__ = "DIM_PARTNER"
    partner_key: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=False)
    partner_id: Mapped[str] = mapped_column(String(100))
    partner_name: Mapped[str] = mapped_column(String(200))
    partner_type: Mapped[str | None] = mapped_column(String(100))
    partner_tier: Mapped[str | None] = mapped_column(String(50))
    partner_region_key: Mapped[int | None] = mapped_column(Integer, ForeignKey("DIM_REGION.region_key"))
    owner_name: Mapped[str | None] = mapped_column(String(150))
    is_active: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)


class MetricCatalog(Base):
    __tablename__ = "METRIC_CATALOG"
    metric_key: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    metric_code: Mapped[str] = mapped_column(String(50), unique=True)
    metric_name: Mapped[str] = mapped_column(String(100))
    metric_description: Mapped[str | None] = mapped_column(String(500))
    metric_category: Mapped[str | None] = mapped_column(String(50))
    unit_of_measure: Mapped[str | None] = mapped_column(String(30))
    data_type: Mapped[str | None] = mapped_column(String(20))
    aggregation_rule: Mapped[str | None] = mapped_column(String(30))
    formula_description: Mapped[str | None] = mapped_column(String(500))
    source_table: Mapped[str | None] = mapped_column(String(300))
    source_column: Mapped[str | None] = mapped_column(String(150))
    valid_grain: Mapped[str | None] = mapped_column(String(300))
    is_optimizable: Mapped[int] = mapped_column(Integer)
    storage_mode: Mapped[str | None] = mapped_column(String(30))
    is_active: Mapped[int] = mapped_column(Integer)


# ----------------------------------------------------------------------------- baseline
class BaselineVersion(Base):
    __tablename__ = "BASELINE_VERSION"
    baseline_version_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    baseline_name: Mapped[str] = mapped_column(String(150))
    planning_year: Mapped[str] = mapped_column(String(10))
    data_as_of_date: Mapped[date] = mapped_column(Date)
    current_quarter_key: Mapped[int] = mapped_column(Integer, ForeignKey("DIM_FISCAL_QUARTER.quarter_key"))
    version_number: Mapped[int] = mapped_column(Integer)
    baseline_status: Mapped[str] = mapped_column(String(30))
    source_description: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[str | None] = mapped_column(String(150))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)


class FactBaselinePlanning(Base):
    __tablename__ = "FACT_BASELINE_PLANNING"
    baseline_record_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    baseline_version_id: Mapped[int] = mapped_column(BigId, ForeignKey("BASELINE_VERSION.baseline_version_id"))
    quarter_key: Mapped[int] = mapped_column(Integer, ForeignKey("DIM_FISCAL_QUARTER.quarter_key"))
    region_key: Mapped[int] = mapped_column(Integer, ForeignKey("DIM_REGION.region_key"))
    customer_key: Mapped[int] = mapped_column(BigId, ForeignKey("DIM_CUSTOMER.customer_key"))
    product_key: Mapped[int] = mapped_column(BigId, ForeignKey("DIM_PRODUCT.product_key"))
    partner_key: Mapped[int | None] = mapped_column(BigId, ForeignKey("DIM_PARTNER.partner_key"))
    metric_key: Mapped[int] = mapped_column(Integer, ForeignKey("METRIC_CATALOG.metric_key"))
    metric_value: Mapped[float] = mapped_column(Amount)
    source_table: Mapped[str | None] = mapped_column(String(150))
    source_record_reference: Mapped[str | None] = mapped_column(String(200))
    source_grain: Mapped[str | None] = mapped_column(String(300))
    transformation_rule: Mapped[str | None] = mapped_column(String(500))
    data_quality_status: Mapped[str | None] = mapped_column(String(30))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (
        Index("ix_baseline_version_quarter", "baseline_version_id", "quarter_key"),
        Index("ix_baseline_version_metric", "baseline_version_id", "metric_key"),
    )


# ----------------------------------------------------------------------------- scenarios
class ScenarioMaster(Base):
    __tablename__ = "SCENARIO_MASTER"
    scenario_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    scenario_name: Mapped[str] = mapped_column(String(150))
    scenario_description: Mapped[str | None] = mapped_column(String(500))
    scenario_type: Mapped[str] = mapped_column(String(50))
    planning_year: Mapped[str | None] = mapped_column(String(10))
    baseline_version_id: Mapped[int | None] = mapped_column(BigId, ForeignKey("BASELINE_VERSION.baseline_version_id"))
    scenario_status: Mapped[str] = mapped_column(String(30))
    scenario_version: Mapped[int] = mapped_column(Integer)
    parent_scenario_id: Mapped[int | None] = mapped_column(BigId, ForeignKey("SCENARIO_MASTER.scenario_id"))
    created_by: Mapped[str | None] = mapped_column(String(150))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    approved_by: Mapped[str | None] = mapped_column(String(150))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)


class ScenarioParameter(Base):
    __tablename__ = "SCENARIO_PARAMETERS"
    scenario_parameter_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    scenario_id: Mapped[int] = mapped_column(BigId, ForeignKey("SCENARIO_MASTER.scenario_id"))
    scenario_version: Mapped[int] = mapped_column(Integer)
    parameter_code: Mapped[str] = mapped_column(String(100))
    parameter_name: Mapped[str | None] = mapped_column(String(150))
    parameter_category: Mapped[str | None] = mapped_column(String(50))
    metric_key: Mapped[int | None] = mapped_column(Integer, ForeignKey("METRIC_CATALOG.metric_key"))
    comparison_operator: Mapped[str | None] = mapped_column(String(10))
    value_basis: Mapped[str | None] = mapped_column(String(50))
    parameter_value_numeric: Mapped[float | None] = mapped_column(Numeric(20, 6, asdecimal=False))
    parameter_value_text: Mapped[str | None] = mapped_column(String(1000))
    parameter_unit: Mapped[str | None] = mapped_column(String(30))
    parameter_scope: Mapped[str | None] = mapped_column(String(100))
    region_key: Mapped[int | None] = mapped_column(Integer, ForeignKey("DIM_REGION.region_key"))
    customer_key: Mapped[int | None] = mapped_column(BigId, ForeignKey("DIM_CUSTOMER.customer_key"))
    product_key: Mapped[int | None] = mapped_column(BigId, ForeignKey("DIM_PRODUCT.product_key"))
    quarter_key: Mapped[int | None] = mapped_column(Integer, ForeignKey("DIM_FISCAL_QUARTER.quarter_key"))
    is_active: Mapped[int] = mapped_column(Integer)
    parameter_version: Mapped[int] = mapped_column(Integer)
    created_by: Mapped[str | None] = mapped_column(String(150))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (Index("ix_param_scenario_version", "scenario_id", "scenario_version"),)


class PlanningSession(Base):
    __tablename__ = "PLANNING_SESSION"
    session_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(150))
    planning_year: Mapped[str | None] = mapped_column(String(10))
    baseline_version_id: Mapped[int | None] = mapped_column(BigId, ForeignKey("BASELINE_VERSION.baseline_version_id"))
    active_scenario_id: Mapped[int | None] = mapped_column(BigId, ForeignKey("SCENARIO_MASTER.scenario_id"))
    session_status: Mapped[str] = mapped_column(String(30))
    workflow_stage: Mapped[str | None] = mapped_column(String(50))
    pending_inputs: Mapped[str | None] = mapped_column(Text)
    pending_question: Mapped[str | None] = mapped_column(String(1000))
    # use_alter: sessions and executions reference each other.
    last_execution_id: Mapped[int | None] = mapped_column(
        BigId, ForeignKey("SCENARIO_EXECUTION_LOG.execution_id", use_alter=True))
    conversation_reference: Mapped[str | None] = mapped_column(String(200))
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class ScenarioExecutionLog(Base):
    __tablename__ = "SCENARIO_EXECUTION_LOG"
    execution_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    scenario_id: Mapped[int] = mapped_column(BigId, ForeignKey("SCENARIO_MASTER.scenario_id"))
    scenario_version: Mapped[int] = mapped_column(Integer)
    session_id: Mapped[int | None] = mapped_column(BigId, ForeignKey("PLANNING_SESSION.session_id"))
    execution_number: Mapped[int] = mapped_column(Integer)
    allocation_stage: Mapped[str | None] = mapped_column(String(50))
    execution_status: Mapped[str] = mapped_column(String(30))
    request_reference: Mapped[str | None] = mapped_column(String(200))
    response_reference: Mapped[str | None] = mapped_column(String(200))
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(String(1000))
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (
        UniqueConstraint("execution_id", "scenario_id", name="uq_execution_scenario"),
        UniqueConstraint("scenario_id", "execution_number", name="uq_scenario_execution_number"),
    )


class FactScenarioResult(Base):
    __tablename__ = "FACT_SCENARIO_RESULT"
    scenario_result_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    scenario_id: Mapped[int] = mapped_column(BigId)
    execution_id: Mapped[int] = mapped_column(BigId)
    quarter_key: Mapped[int] = mapped_column(Integer, ForeignKey("DIM_FISCAL_QUARTER.quarter_key"))
    region_key: Mapped[int] = mapped_column(Integer, ForeignKey("DIM_REGION.region_key"))
    customer_key: Mapped[int] = mapped_column(BigId, ForeignKey("DIM_CUSTOMER.customer_key"))
    product_key: Mapped[int] = mapped_column(BigId, ForeignKey("DIM_PRODUCT.product_key"))
    partner_key: Mapped[int | None] = mapped_column(BigId, ForeignKey("DIM_PARTNER.partner_key"))
    metric_key: Mapped[int] = mapped_column(Integer, ForeignKey("METRIC_CATALOG.metric_key"))
    baseline_value: Mapped[float | None] = mapped_column(Amount)
    optimized_value: Mapped[float] = mapped_column(Amount)
    delta_value: Mapped[float | None] = mapped_column(Amount)
    allocation_stage: Mapped[str | None] = mapped_column(String(50))
    is_final_result: Mapped[int] = mapped_column(Integer)
    result_status: Mapped[str | None] = mapped_column(String(30))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (
        # Composite FK: a result's scenario must be the execution's scenario.
        ForeignKeyConstraint(["execution_id", "scenario_id"],
                             ["SCENARIO_EXECUTION_LOG.execution_id", "SCENARIO_EXECUTION_LOG.scenario_id"]),
        Index("ix_result_execution", "execution_id", "metric_key"),
        Index("ix_result_execution_cell", "execution_id", "region_key", "customer_key", "product_key", "partner_key"),
    )


class AllocationWeight(Base):
    """Business-editable change-resistance weights read by the optimizer (sales_optimizer.data.loader.load_weights).
    Effective weight of a cell = product of the weights of every active row whose scope contains it (default 1).
    weight > 1: the slice resists change (e.g. a protected customer); < 1: it absorbs more of the change (e.g. a
    launch product). scope_field is an optimizer scope field: region_keys, mega_regions, customer_keys, gtm_groups,
    product_keys, brands, families, business_units, partner_keys, partner_tiers."""
    __tablename__ = "ALLOCATION_WEIGHT"
    weight_id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=False)
    scope_field: Mapped[str] = mapped_column(String(50))
    member: Mapped[str] = mapped_column(String(200))
    weight: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False))
    applies_to: Mapped[str] = mapped_column(String(10))       # SI | ST | BOTH
    note: Mapped[str | None] = mapped_column(String(500))
    is_active: Mapped[int] = mapped_column(Integer)
    created_by: Mapped[str | None] = mapped_column(String(150))
    created_at: Mapped[datetime | None] = mapped_column(DateTime)


class CustomerPerformanceWeight(Base):
    """Customer x region performance scores from history, used when a scenario distributes volume WEIGHTED by past
    performance (share of an increase ~ baseline x score, of a decrease ~ baseline / score). Computed by the data
    pipeline (scripts/generate_synthetic_data.py -> sales_optimizer.data.performance); `override_score` lets the
    business replace a computed score."""
    __tablename__ = "CUSTOMER_PERFORMANCE_WEIGHT"
    performance_weight_id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=False)
    baseline_version_id: Mapped[int] = mapped_column(BigId, ForeignKey("BASELINE_VERSION.baseline_version_id"))
    customer_key: Mapped[int] = mapped_column(BigId, ForeignKey("DIM_CUSTOMER.customer_key"))
    master_customer_key: Mapped[int | None] = mapped_column(BigId)
    region_key: Mapped[int] = mapped_column(Integer, ForeignKey("DIM_REGION.region_key"))
    history_quarters: Mapped[int] = mapped_column(Integer)
    st_growth_pct: Mapped[float | None] = mapped_column(Numeric(12, 4, asdecimal=False))
    sell_through_pct: Mapped[float | None] = mapped_column(Numeric(12, 4, asdecimal=False))
    woi: Mapped[float | None] = mapped_column(Numeric(12, 4, asdecimal=False))
    regional_score: Mapped[float | None] = mapped_column(Numeric(12, 6, asdecimal=False))
    overall_score: Mapped[float | None] = mapped_column(Numeric(12, 6, asdecimal=False))
    score: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False))
    override_score: Mapped[float | None] = mapped_column(Numeric(12, 6, asdecimal=False))
    method: Mapped[str | None] = mapped_column(String(300))
    computed_at: Mapped[datetime | None] = mapped_column(DateTime)


# ----------------------------------------------------------------------------- orchestrator-only
class ChatMessage(Base):
    """Conversation history. Planning state is NOT read from here."""
    __tablename__ = "CHAT_MESSAGE"
    message_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    session_id: Mapped[int] = mapped_column(BigId, ForeignKey("PLANNING_SESSION.session_id"))
    role: Mapped[str] = mapped_column(String(20))           # user | assistant
    content: Mapped[str] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(String(50))
    scenario_id: Mapped[int | None] = mapped_column(BigId)
    payload_json: Mapped[str | None] = mapped_column(Text)  # cards (preview, results, tables)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    __table_args__ = (Index("ix_message_session", "session_id", "message_id"),)


class QueryAuditLog(Base):
    """Every read of planning data (who, what, which tables, how long, how many rows).
    template_name is the approved template or the internal read name (persistence/audit.py)."""
    __tablename__ = "QUERY_AUDIT_LOG"
    query_log_id: Mapped[int] = mapped_column(BigId, primary_key=True)
    session_id: Mapped[int | None] = mapped_column(BigId)
    user_id: Mapped[str | None] = mapped_column(String(150))
    template_name: Mapped[str] = mapped_column(String(100))
    source_tables: Mapped[str | None] = mapped_column(String(300))   # comma-separated table names
    parameters_json: Mapped[str | None] = mapped_column(Text)
    row_count: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30))
    error_message: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime)


# CSV-backed tables in dependency order (used by the seed loader).
SEED_TABLES = [DimFiscalQuarter, DimRegion, DimCustomer, DimProduct, DimPartner, MetricCatalog,
               BaselineVersion, FactBaselinePlanning, ScenarioMaster, ScenarioParameter,
               PlanningSession, ScenarioExecutionLog, FactScenarioResult, AllocationWeight, CustomerPerformanceWeight]

"""
Database engine, session factory and first-run seeding.

The CSVs in synthetic_data/ are read-only seed data. On first start (or with
reset=True) they are loaded into the working SQLite database; every change the
orchestrator makes (sessions, scenarios, executions, messages) is written to
SQLite, never back to the CSVs. Switching to Azure SQL / Fabric SQL only needs
a different DATABASE_URL.
"""
from __future__ import annotations

import csv
import logging
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import (Date, DateTime, Integer, Numeric, create_engine, event, func, insert, inspect, select, text,
                        update)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.persistence.models import SEED_TABLES, Base, PlanningSession

log = logging.getLogger(__name__)
_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


def get_engine() -> Engine:
    global _engine, _SessionLocal
    if _engine is None:
        url = get_settings().database_url
        if url.startswith("sqlite:///"):
            Path(url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
        if url.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _):  # enforce FKs, better concurrency
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


@contextmanager
def session_scope():
    """Transactional scope: commit on success, rollback on error."""
    get_engine()
    db: Session = _SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def reset_engine() -> None:
    """Disposes the engine (used by tests that switch databases)."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine, _SessionLocal = None, None


# ----------------------------------------------------------------------------- seeding
def _converter(column):
    """CSV text -> Python value for one column ('' becomes NULL)."""
    t = column.type
    if isinstance(t, DateTime):
        return lambda v: datetime.fromisoformat(v) if v else None
    if isinstance(t, Date):
        return lambda v: date.fromisoformat(v) if v else None
    if isinstance(t, Numeric):
        return lambda v: float(v) if v != "" else None
    if isinstance(t, Integer) or "INT" in str(t).upper():
        return lambda v: int(float(v)) if v != "" else None
    return lambda v: v if v != "" else None


def seed_from_csv(csv_dir: Path, engine: Engine) -> dict[str, int]:
    """Loads every CSV table. Session.last_execution_id is filled in after the
    execution log exists because the two tables reference each other."""
    counts: dict[str, int] = {}
    deferred_last_exec: dict[int, int] = {}
    with engine.begin() as conn:
        for model in SEED_TABLES:
            table = model.__table__
            path = csv_dir / f"{table.name}.csv"
            if not path.exists():
                raise FileNotFoundError(f"Seed file missing: {path}")
            conv = {c.name: _converter(c) for c in table.columns}
            with open(path, newline="", encoding="utf-8") as fh:
                rows = []
                for raw in csv.DictReader(fh):
                    row = {k: conv[k](v) for k, v in raw.items() if k in conv}
                    if model is PlanningSession and row.get("last_execution_id"):
                        deferred_last_exec[row["session_id"]] = row.pop("last_execution_id")
                    rows.append(row)
            for i in range(0, len(rows), 5000):
                conn.execute(insert(table), rows[i:i + 5000])
            counts[table.name] = len(rows)
        for sid, eid in deferred_last_exec.items():
            conn.execute(update(PlanningSession.__table__).where(PlanningSession.__table__.c.session_id == sid)
                         .values(last_execution_id=eid))
    return counts


def _add_missing_columns(engine: Engine) -> None:
    """Lightweight upgrade for an existing database: create_all() never alters a
    table, so nullable columns added to the models later (e.g.
    QUERY_AUDIT_LOG.source_tables) are added here with ALTER TABLE ADD COLUMN.
    Existing rows keep NULL. (A real migration tool replaces this on Azure SQL.)"""
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have and col.nullable and not col.primary_key:
                    ddl = col.type.compile(dialect=engine.dialect)
                    conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}'))
                    log.info("Added column %s.%s", table.name, col.name)


NEW_SEED_TABLES = ("ALLOCATION_WEIGHT", "CUSTOMER_PERFORMANCE_WEIGHT")   # reference tables added after first release


def _seed_new_tables(engine: Engine) -> None:
    """Upgrade for an existing database: a reference table added later (weights, performance scores) is created empty
    by create_all(); fill it from its seed CSV. Only empty tables in NEW_SEED_TABLES are touched - never scenarios,
    runs or sessions."""
    csv_dir = get_settings().seed_csv_dir
    for model in SEED_TABLES:
        table = model.__table__
        path = csv_dir / f"{table.name}.csv"
        if table.name not in NEW_SEED_TABLES or not path.exists():
            continue
        with engine.begin() as conn:
            if conn.execute(select(func.count()).select_from(table)).scalar():
                continue
            conv = {c.name: _converter(c) for c in table.columns}
            with open(path, newline="", encoding="utf-8") as fh:
                rows = [{k: conv[k](v) for k, v in raw.items() if k in conv} for raw in csv.DictReader(fh)]
            if rows:
                conn.execute(insert(table), rows)
                log.info("Seeded new table %s (%d rows)", table.name, len(rows))


def init_database(reset: bool = False) -> dict[str, int] | None:
    """Creates tables and seeds them from CSV when the database is empty."""
    engine = get_engine()
    if reset:
        url = get_settings().database_url
        if url.startswith("sqlite:///"):
            # Sessions and executions reference each other; deleting the file is
            # the clean way to reset a local SQLite database.
            reset_engine()
            db_file = Path(url[len("sqlite:///"):])
            for suffix in ("", "-wal", "-shm"):
                Path(str(db_file) + suffix).unlink(missing_ok=True)
            engine = get_engine()
        else:
            Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    with engine.connect() as conn:
        seeded = conn.execute(select(func.count()).select_from(SEED_TABLES[0].__table__)).scalar()
    if seeded:
        _seed_new_tables(engine)
        return None
    counts = seed_from_csv(get_settings().seed_csv_dir, engine)
    log.info("Seeded database from %s: %s", get_settings().seed_csv_dir, counts)
    return counts


if __name__ == "__main__":  # python -m app.persistence.db [--reset]
    import sys
    logging.basicConfig(level=logging.INFO)
    print(init_database(reset="--reset" in sys.argv) or "Database already seeded (use --reset to reload)")

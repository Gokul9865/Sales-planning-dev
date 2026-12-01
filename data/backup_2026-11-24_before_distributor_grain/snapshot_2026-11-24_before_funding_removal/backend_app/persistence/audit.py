"""
Read audit - one QUERY_AUDIT_LOG row for every read of planning data.

Two kinds of reads exist:
  * approved query templates (context/query_service.py) - audited there;
  * internal / bulk reads that do not go through a template: the optimizer
    adapter loading baseline cells, the execution service reading the baseline
    to validate and store results, the Data Analyst's DataStore load and each
    generated program run, and Data Explorer table browsing. These use
    `audited_read()` from this module.

Every row records WHAT was read (template / read name + source_tables), WHO
(session_id, user_id), HOW MUCH (row_count) and HOW LONG (duration_ms).

The session and user are taken from a context variable set once per chat turn
(`audit_context`), so deep code such as the optimizer adapter does not need
them passed through every call. Auditing never breaks a user request.
"""
from __future__ import annotations

import contextvars
import json
import time
from contextlib import contextmanager
from datetime import datetime

_CTX: contextvars.ContextVar[dict] = contextvars.ContextVar("audit_ctx", default={})


@contextmanager
def audit_context(session_id: int | None = None, user_id: str | None = None):
    """Attributes every read inside the block to this session / user."""
    token = _CTX.set({"session_id": session_id, "user_id": user_id})
    try:
        yield
    finally:
        _CTX.reset(token)


def current() -> dict:
    return _CTX.get()


def record(name: str, tables: list[str] | str, rows: int | None, ms: int, params: dict | None = None,
           status: str = "OK", error: str | None = None, session_id: int | None = None,
           user_id: str | None = None) -> None:
    """Writes one QUERY_AUDIT_LOG row. Explicit session/user win over the context."""
    from app.persistence.db import session_scope           # local import: db imports models
    from app.persistence.models import QueryAuditLog
    ctx = current()
    tables = [tables] if isinstance(tables, str) else list(tables)
    try:
        with session_scope() as db:
            db.add(QueryAuditLog(
                session_id=session_id if session_id is not None else ctx.get("session_id"),
                user_id=user_id if user_id is not None else ctx.get("user_id"),
                template_name=name, source_tables=",".join(sorted(set(tables))) or None,
                parameters_json=json.dumps(params, default=str) if params is not None else None,
                row_count=rows, duration_ms=ms, status=status,
                error_message=(error or "")[:1000] or None, created_at=datetime.now()))
    except Exception:  # auditing must never break a user request
        pass


class _Read:
    rows: int | None = None


@contextmanager
def audited_read(name: str, tables: list[str] | str, params: dict | None = None):
    """Times the block and records it; set `.rows` on the yielded object.

        with audited_read("optimizer_baseline_load", "FACT_BASELINE_PLANNING", {...}) as a:
            rows = ...
            a.rows = len(rows)
    """
    a, started = _Read(), time.perf_counter()
    try:
        yield a
    except Exception as exc:
        record(name, tables, a.rows, int((time.perf_counter() - started) * 1000), params, "ERROR", str(exc))
        raise
    record(name, tables, a.rows, int((time.perf_counter() - started) * 1000), params)

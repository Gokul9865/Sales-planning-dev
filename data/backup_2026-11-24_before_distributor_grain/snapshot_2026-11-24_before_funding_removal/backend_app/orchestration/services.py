"""
Service container: one place that wires settings, metadata, data access,
scenario/execution services, the optimizer adapter, the data agent and the LLM
client. Tests build their own container with a scripted LLM or a failing optimizer.
"""
from __future__ import annotations

from collections import defaultdict

from app.agents import (clarifier, data_analyst, data_qa, infeasibility, parameter_extractor,  # noqa: F401
                        result_explainer, supervisor)  # (imports register the scripted handlers)
from app.context.fabric_adapter import ContextCache, MockFabricDataAgent
from app.context.planning_context import PlanningContextAgent
from app.context.query_service import QueryService
from app.core.config import get_settings
from app.data_agent.python_agent import PythonDataAgent
from app.domain.metadata import MetadataRegistry
from app.integrations.optimizer.adapter import OptimizerAdapter, build_adapter
from app.llm.client import LLMClient, build_llm
from app.persistence.db import session_scope
from app.scenario.execution import ExecutionService
from app.scenario.service import ScenarioService
from app.session.service import SessionService


class Services:
    def __init__(self, llm: LLMClient | None = None, adapter: OptimizerAdapter | None = None):
        self.settings = get_settings()
        self._meta: MetadataRegistry | None = None
        self.query = QueryService(self.meta)
        self.scenarios = ScenarioService(self.meta)
        self.sessions = SessionService()
        self.adapter = adapter or build_adapter(self.meta)
        self.execution = ExecutionService(self.meta, self.adapter)
        self.llm = llm or build_llm()
        self.planning_context = PlanningContextAgent(self)
        # Data questions: Python code-writing agent now; swap for FabricDataAgent later (same interface).
        self.data_agent = PythonDataAgent(self.llm, self.meta)
        self._caches: dict[int, ContextCache] = defaultdict(ContextCache)

    def meta(self) -> MetadataRegistry:
        if self._meta is None:
            with session_scope() as db:
                self._meta = MetadataRegistry.load(db)
        return self._meta

    def refresh_meta(self) -> None:
        self._meta = None

    def clear_caches(self) -> None:
        """After a scenario is deleted: cached results keyed by scenario / run ids must not be reused
        (SQLite may hand out a deleted id again)."""
        self._caches.clear()
        getattr(self.adapter, "_data_cache", {}).clear()

    def fabric(self, session_id: int | None) -> MockFabricDataAgent:
        """Per-session context cache so one user's cached context never leaks into another session."""
        return MockFabricDataAgent(self.query, self._caches[session_id or 0])

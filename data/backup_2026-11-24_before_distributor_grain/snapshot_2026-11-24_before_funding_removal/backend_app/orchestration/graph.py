"""
LangGraph assembly and the chat entry point.

* build_graph(): registers the nodes (routing is done by Command(goto=...)
  inside each node) and compiles with a SQLite checkpointer, so a paused
  conversation (clarification / confirmation) survives a backend restart.
* ChatService.send(): stores the user message, then either RESUMES the paused
  run for this session (Command(resume=message)) or starts a new run.
  The thread id is the planning session id.
"""
from __future__ import annotations

import logging
import sqlite3
import traceback

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command

from app.domain.validation import validate_scenario
from app.orchestration.nodes import GraphState, Nodes
from app.persistence.audit import audit_context
from app.persistence.db import session_scope

log = logging.getLogger("orchestrator")
NODE_NAMES = ["load_session", "route", "extract_parameters", "apply_changes", "check_scenario", "clarify", "explain_conflicts",
              "prepare_preview", "do_confirmed", "cancel", "explain_outcome", "result_qa", "compare", "data_qa",
              "request_approval", "switch_scenario", "show_scenario", "list_scenarios", "help", "finalize", "await_user"]


def build_graph(services, checkpoint_path):
    nodes = Nodes(services)
    g = StateGraph(GraphState)
    for name in NODE_NAMES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "load_session")
    g.add_edge("load_session", "route")
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(checkpoint_path), check_same_thread=False)
    return g.compile(checkpointer=SqliteSaver(conn))


class ChatService:
    def __init__(self, services, graph):
        self.s = services
        self.graph = graph

    @staticmethod
    def _config(session_id: int) -> dict:
        return {"configurable": {"thread_id": f"session-{session_id}"}}

    def is_paused(self, session_id: int) -> bool:
        snap = self.graph.get_state(self._config(session_id))
        return any(t.interrupts for t in snap.tasks)

    def send(self, session_id: int, message: str, user_id: str) -> dict:
        with session_scope() as db:
            if self.s.sessions.get(db, session_id) is None:
                raise KeyError(f"Session {session_id} not found")
            self.s.sessions.add_message(db, session_id, "user", message)
        config = self._config(session_id)
        try:
            with audit_context(session_id, user_id):   # data reads during this turn are audited to this session
                if self.is_paused(session_id):
                    state = self.graph.invoke(Command(resume=message), config)
                else:
                    state = self.graph.invoke({"session_id": session_id, "user_id": user_id, "user_message": message,
                                               "pending": None}, config)
        except Exception as exc:  # never leave the user without an answer
            log.error("Workflow error: %s\n%s", exc, traceback.format_exc())
            reply = f"Sorry, something went wrong while processing that ({type(exc).__name__}: {exc}). Please try again."
            with session_scope() as db:
                self.s.sessions.add_message(db, session_id, "assistant", reply, intent="ERROR")
            return {**self.status(session_id), "reply": reply, "cards": [], "status": "error"}
        return {**self.status(session_id), "reply": state.get("reply", ""), "cards": state.get("cards") or [],
                "status": state.get("status", "ok"), "intent": (state.get("route") or {}).get("intent")}

    def status(self, session_id: int) -> dict:
        """Current session + active scenario state for the UI (from the database)."""
        snap = self.graph.get_state(self._config(session_id))
        pending = (snap.values or {}).get("pending") if self.is_paused(session_id) else None
        with session_scope() as db:
            sess = self.s.sessions.get(db, session_id)
            st = self.s.scenarios.load_state(db, sess["active_scenario_id"]) if sess["active_scenario_id"] else None
        scenario = None
        if st:
            rep = validate_scenario(st, self.s.meta(), self.s.settings)
            scenario = {**st.summary(), "state": st.model_dump(), "missing": [m.model_dump() for m in rep.missing],
                        "errors": [e.message for e in rep.errors], "warnings": [w.message for w in rep.warnings]}
        return {"session_id": session_id, "session": sess, "scenario": scenario,
                "pending": {k: v for k, v in pending.items() if k in ("kind", "action", "question", "field", "options")}
                if pending else None, "workflow_stage": sess["workflow_stage"]}

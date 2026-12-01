"""
Session & conversation persistence.

Three kinds of state are kept apart on purpose:
  * Conversation history -> CHAT_MESSAGE (what was said; never used as the
    source of truth for parameters).
  * Session state        -> PLANNING_SESSION (active scenario, workflow stage,
    pending question / inputs, last execution).
  * Scenario state       -> SCENARIO_MASTER + SCENARIO_PARAMETERS (scenario service).
LangGraph checkpoints (separate SQLite file) hold the paused workflow position.
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import select

from app.persistence.models import ChatMessage, PlanningSession


def _session_dict(s: PlanningSession) -> dict:
    return {"session_id": s.session_id, "user_id": s.user_id, "planning_year": s.planning_year,
            "baseline_version_id": s.baseline_version_id, "active_scenario_id": s.active_scenario_id,
            "session_status": s.session_status, "workflow_stage": s.workflow_stage,
            "pending_inputs": json.loads(s.pending_inputs or "[]"), "pending_question": s.pending_question,
            "last_execution_id": s.last_execution_id,
            "last_activity_at": s.last_activity_at.isoformat() if s.last_activity_at else None,
            "created_at": s.created_at.isoformat() if s.created_at else None}


class SessionService:
    def create(self, db, user_id: str, title: str | None = None) -> dict:
        now = datetime.now()
        s = PlanningSession(user_id=user_id, session_status="ACTIVE", workflow_stage="IDLE", pending_inputs="[]",
                            conversation_reference=title, last_activity_at=now, created_at=now, updated_at=now)
        db.add(s)
        db.flush()
        s.conversation_reference = title or f"CONV-{s.session_id}"
        return _session_dict(s)

    def get(self, db, session_id: int) -> dict | None:
        s = db.get(PlanningSession, session_id)
        return _session_dict(s) if s else None

    def list(self, db, user_id: str | None = None) -> list[dict]:
        stmt = select(PlanningSession).order_by(PlanningSession.last_activity_at.desc())
        if user_id:
            stmt = stmt.where(PlanningSession.user_id == user_id)
        out = []
        for s in db.scalars(stmt):
            d = _session_dict(s)
            first = db.scalars(select(ChatMessage).where(ChatMessage.session_id == s.session_id,
                                                         ChatMessage.role == "user").order_by(ChatMessage.message_id)).first()
            d["title"] = (first.content[:60] if first else s.conversation_reference) or f"Session {s.session_id}"
            out.append(d)
        return out

    def update(self, db, session_id: int, **fields) -> None:
        s = db.get(PlanningSession, session_id)
        if "pending_inputs" in fields:
            fields["pending_inputs"] = json.dumps(fields["pending_inputs"] or [])
        for k, v in fields.items():
            setattr(s, k, v)
        s.last_activity_at = s.updated_at = datetime.now()

    def add_message(self, db, session_id: int, role: str, content: str, intent: str | None = None,
                    scenario_id: int | None = None, payload: dict | list | None = None) -> int:
        m = ChatMessage(session_id=session_id, role=role, content=content, intent=intent, scenario_id=scenario_id,
                        payload_json=json.dumps(payload, default=str) if payload else None, created_at=datetime.now())
        db.add(m)
        db.flush()
        return m.message_id

    def messages(self, db, session_id: int, limit: int | None = None) -> list[dict]:
        stmt = select(ChatMessage).where(ChatMessage.session_id == session_id).order_by(ChatMessage.message_id.desc())
        if limit:
            stmt = stmt.limit(limit)
        rows = list(db.scalars(stmt))[::-1]
        return [{"message_id": m.message_id, "role": m.role, "content": m.content, "intent": m.intent,
                 "scenario_id": m.scenario_id, "cards": json.loads(m.payload_json) if m.payload_json else [],
                 "created_at": m.created_at.isoformat()} for m in rows]

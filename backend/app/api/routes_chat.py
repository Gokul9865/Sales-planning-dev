"""
Session and chat APIs: the endpoints the API team calls.

POST /api/chat runs one conversational turn through the LangGraph workflow and
returns the reply, any cards (preview / results / tables), the explicit
pending state (clarification or confirmation) and the active scenario state.
The request / response contract and examples live in openapi_docs.py (Swagger).
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Request

from app.api.openapi_docs import (CHAT_REQUEST_EXAMPLES, CHAT_RESPONSE_EXAMPLES, ChatRequest, ChatResponse, ChatStatus,
                                  SessionCreate, SessionOut)
from app.persistence.db import session_scope

router = APIRouter(prefix="/api", tags=["chatbot"])
NOT_FOUND = {404: {"description": "Session not found"}}


def _svc(request: Request):
    return request.app.state.services


@router.post("/sessions", response_model=SessionOut, summary="1. Create a chat session")
def create_session(body: SessionCreate, request: Request):
    """Starts a new conversation. Keep the returned `session_id` and pass it with every `POST /api/chat`.
    The conversation state (open questions, active scenario) is stored on the server."""
    s = _svc(request)
    with session_scope() as db:
        return s.sessions.create(db, body.user_id or s.settings.default_user_id, body.title)


@router.get("/sessions", response_model=list[SessionOut], summary="List sessions")
def list_sessions(request: Request, user_id: str | None = None):
    """Sessions, newest first; filter by `user_id`."""
    with session_scope() as db:
        return _svc(request).sessions.list(db, user_id)


@router.get("/sessions/{session_id}", response_model=ChatStatus, responses=NOT_FOUND,
            summary="Session state (active scenario + open question)")
def get_session(session_id: int, request: Request):
    """Same as `GET /api/chat/{session_id}/status`: use it to restore a conversation in the UI."""
    with session_scope() as db:
        if _svc(request).sessions.get(db, session_id) is None:
            raise HTTPException(404, "Session not found")
    return request.app.state.chat.status(session_id)


@router.get("/sessions/{session_id}/messages", response_model=list[dict[str, Any]], responses=NOT_FOUND,
            summary="Conversation history")
def get_messages(session_id: int, request: Request):
    """All messages of the session (user and assistant), with their cards."""
    with session_scope() as db:
        if _svc(request).sessions.get(db, session_id) is None:
            raise HTTPException(404, "Session not found")
        return _svc(request).sessions.messages(db, session_id)


@router.post("/chat", response_model=ChatResponse, summary="2. Send a message to the chatbot",
             responses={200: {"description": "The chatbot's turn. Check `status` for what comes next.",
                              "content": {"application/json": {"examples": CHAT_RESPONSE_EXAMPLES}}},
                        404: {"description": "Session not found"},
                        422: {"description": "Empty or too long message (max 4,000 characters)"}})
def chat(body: Annotated[ChatRequest, Body(openapi_examples=CHAT_REQUEST_EXAMPLES)], request: Request):
    """Runs one conversational turn.

    * `status = awaiting_clarification`: send the answer to `pending.question` as the next message.
    * `status = awaiting_confirmation`: send `yes` to run the optimizer, or a change.
    * `status = ok`: the turn is finished.

    The call can take 5 to 60 s (LLM agents and optimizer). Use a timeout of at least 120 s, and send the
    messages of one session one at a time."""
    s = _svc(request)
    try:
        return request.app.state.chat.send(body.session_id, body.message.strip(), body.user_id or s.settings.default_user_id)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0] if exc.args else "Session not found") from exc


@router.get("/chat/{session_id}/status", response_model=ChatStatus, responses=NOT_FOUND,
            summary="Current state without sending a message")
def chat_status(session_id: int, request: Request):
    """The active scenario and the open question (`pending`), e.g. after a page reload."""
    with session_scope() as db:
        if _svc(request).sessions.get(db, session_id) is None:
            raise HTTPException(404, "Session not found")
    return request.app.state.chat.status(session_id)


@router.get("/system", tags=["system"], summary="Health check and configuration")
def system_info(request: Request):
    """Which LLM provider and optimizer are active. Returns 200 when the service is ready."""
    s = _svc(request)
    return {"llm_provider": s.llm.provider, "optimizer": s.adapter.name, "synthetic_data": True,
            "database": s.settings.database_url.split("///")[-1].split("/")[-1]}

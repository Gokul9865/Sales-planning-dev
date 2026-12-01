"""
FastAPI application entry point.

Start (from the project root):
    .venv\\Scripts\\python -m uvicorn app.main:app --app-dir backend --port 8000
Then open http://localhost:8000 (chat), http://localhost:8000/#explorer and
http://localhost:8000/docs (Swagger: API contract for the API team, with "Try it out").

Startup: create/seed the SQLite database from synthetic_data/ CSVs if empty,
wire services, compile the LangGraph workflow with its SQLite checkpointer.
The static frontend (frontend/) is served from the same origin.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import re

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api import routes_chat, routes_data, routes_optimizer, routes_scenarios
from app.api.openapi_docs import DESCRIPTION, TAGS
from app.core.config import PROJECT_ROOT, get_settings
from app.orchestration.graph import ChatService, build_graph
from app.orchestration.services import Services
from app.persistence.db import init_database

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    seeded = init_database()
    if seeded:
        log.info("Database seeded: %s", seeded)
    services = Services()
    app.state.services = services
    app.state.chat = ChatService(services, build_graph(services, get_settings().checkpoint_db_path))
    app.state.confirmations = {}
    log.info("Orchestrator ready (LLM=%s, optimizer=%s)", services.llm.provider, services.adapter.name)
    yield


app = FastAPI(title="AMD Sales Planning AI Orchestrator", version="0.1.0", lifespan=lifespan,
              description=DESCRIPTION, openapi_tags=TAGS,
              swagger_ui_parameters={"docExpansion": "list", "defaultModelsExpandDepth": 0,
                                     "displayRequestDuration": True, "tryItOutEnabled": True})
if get_settings().cors_allow_origins:   # other web apps calling the API from a browser (.env CORS_ALLOW_ORIGINS)
    app.add_middleware(CORSMiddleware, allow_origins=list(get_settings().cors_allow_origins),
                       allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def no_stale_frontend(request, call_next):
    """The no-build frontend is plain files: tell the browser to revalidate them on every load, so a
    new version (e.g. a new button) appears after a refresh instead of an old cached script."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


FRONTEND = PROJECT_ROOT / "frontend"


def _asset_version() -> str:
    """Changes whenever any frontend file changes (latest modification time)."""
    return str(int(max(p.stat().st_mtime for p in FRONTEND.rglob("*") if p.is_file())))


def _versioned(text: str, v: str) -> str:
    """Adds ?v=<version> to the page's script / stylesheet links and to every ES-module import, so a
    browser that cached an older file must fetch the new one (a cached module is otherwise reused)."""
    text = re.sub(r'(src|href)="((?:js/)?[\w.-]+\.(?:js|css))"', rf'\1="\2?v={v}"', text)
    return re.sub(r'from "(\./[\w.-]+\.js)"', rf'from "\1?v={v}"', text)


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index_page():
    return HTMLResponse(_versioned((FRONTEND / "index.html").read_text(encoding="utf-8"), _asset_version()),
                        headers={"Cache-Control": "no-cache"})


@app.get("/js/{name}", include_in_schema=False)
def js_module(name: str):
    path = FRONTEND / "js" / name
    if not re.fullmatch(r"[\w.-]+\.js", name) or not path.is_file():
        raise HTTPException(404, "Not found")
    return Response(_versioned(path.read_text(encoding="utf-8"), _asset_version()), media_type="text/javascript",
                    headers={"Cache-Control": "no-cache"})


app.include_router(routes_chat.router)
app.include_router(routes_scenarios.router)
app.include_router(routes_optimizer.router)
app.include_router(routes_data.router)
app.mount("/", StaticFiles(directory=PROJECT_ROOT / "frontend", html=True), name="frontend")

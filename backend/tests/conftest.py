"""
Test fixtures: every test run uses a fresh temporary SQLite database and
checkpoint file seeded from synthetic_data/, and the offline scripted LLM,
so tests never touch the working database or call a real LLM.
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="sp_tests_"))
os.environ.update({
    "LLM_PROVIDER": "scripted",
    "DATABASE_URL": f"sqlite:///{(TMP / 'test.db').as_posix()}",
    "CHECKPOINT_DB_PATH": str(TMP / "checkpoints.sqlite"),
    "OPTIMIZER_MODE": "mock",
    "MOCK_OPTIMIZER_FAILURE_RATE": "0",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402

get_settings.cache_clear()

from app.persistence.db import init_database, reset_engine, session_scope  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def database():
    reset_engine()
    init_database(reset=True)
    yield


@pytest.fixture(scope="session")
def services(database):
    from app.orchestration.services import Services
    return Services()


@pytest.fixture(scope="session")
def meta(services):
    return services.meta()


@pytest.fixture(scope="session")
def chat(services):
    from app.orchestration.graph import ChatService, build_graph
    return ChatService(services, build_graph(services, get_settings().checkpoint_db_path))


@pytest.fixture
def new_session(services):
    def make(user="user_01"):
        with session_scope() as db:
            return services.sessions.create(db, user)["session_id"]
    return make

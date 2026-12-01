"""
Application settings.

Loaded once from environment variables (and the project-root .env file).
Relative paths are resolved against the project root so the app behaves the
same whether it is started from the project root or from backend/.
Business rules that are not confirmed AMD rules live here so they can be
changed without code edits.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = PROJECT_ROOT / "backend"
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # LLM
    llm_provider: str
    azure_endpoint: str
    azure_api_key: str
    azure_api_version: str
    azure_deployment: str
    azure_fast_deployment: str
    llm_temperature: float
    llm_timeout_seconds: float
    # Data
    seed_csv_dir: Path
    database_url: str
    checkpoint_db_path: Path
    # Optimizer
    optimizer_mode: str
    optimizer_base_url: str
    optimizer_timeout_seconds: float
    # Business rules (configurable assumptions)
    default_target_metric: str
    ask_target_measure: bool
    distributor_woi_floor_weeks: float     # warning when a distributor's weeks of inventory fall below this
    default_max_mix_shift_pct: float
    # Query service
    query_row_limit: int
    query_timeout_seconds: float
    # App
    default_user_id: str
    cors_allow_origins: tuple[str, ...] = ()   # other web apps allowed to call the API from a browser
    optimizer_payload_dir: Path | None = None  # REQ/RESP JSON per run; must belong to ONE database

    @property
    def effective_llm_provider(self) -> str:
        """'auto' resolves to Azure OpenAI only when credentials are present."""
        if self.llm_provider != "auto":
            return self.llm_provider
        if self.azure_endpoint and self.azure_api_key and self.azure_deployment:
            return "azure_openai"
        return "scripted"


def _sqlite_url(url: str) -> str:
    """Makes relative sqlite paths absolute (project-root based)."""
    prefix = "sqlite:///"
    if url.startswith(prefix) and not url.startswith(prefix + "/") and ":memory:" not in url:
        return prefix + str(_path(url[len(prefix):])).replace("\\", "/")
    return url


def _payload_dir(database_url: str, configured: str) -> Path:
    """Optimizer REQ/RESP files are named by execution id, and execution ids restart in every database,
    so each database needs its own folder: data/planning.db -> data/optimizer_payloads (unchanged),
    any other database x.db -> <its folder>/x_optimizer_payloads (tests, test servers)."""
    if configured:
        return _path(configured)
    prefix = "sqlite:///"
    if database_url.startswith(prefix) and ":memory:" not in database_url:
        db = Path(database_url[len(prefix):])
        return db.parent / ("optimizer_payloads" if db.stem == "planning" else f"{db.stem}_optimizer_payloads")
    return _path("./data/optimizer_payloads")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    env = os.environ.get
    database_url = _sqlite_url(env("DATABASE_URL", "sqlite:///./data/planning.db"))
    return Settings(
        llm_provider=env("LLM_PROVIDER", "auto").strip().lower(),
        azure_endpoint=env("AZURE_OPENAI_ENDPOINT", "").strip(),
        azure_api_key=env("AZURE_OPENAI_API_KEY", "").strip(),
        azure_api_version=env("AZURE_OPENAI_API_VERSION", "2024-10-21").strip(),
        azure_deployment=env("AZURE_OPENAI_DEPLOYMENT", "").strip().strip('"'),
        azure_fast_deployment=env("AZURE_OPENAI_FAST_DEPLOYMENT", "").strip().strip('"'),
        llm_temperature=float(env("LLM_TEMPERATURE", "0")),
        llm_timeout_seconds=float(env("LLM_TIMEOUT_SECONDS", "60")),
        seed_csv_dir=_path(env("SEED_CSV_DIR", "./synthetic_data")),
        database_url=database_url,
        checkpoint_db_path=_path(env("CHECKPOINT_DB_PATH", "./data/checkpoints.sqlite")),
        optimizer_mode={"mock": "local"}.get(m := env("OPTIMIZER_MODE", "local").strip().lower(), m),
        optimizer_base_url=env("OPTIMIZER_BASE_URL", "").strip(),
        optimizer_timeout_seconds=float(env("OPTIMIZER_TIMEOUT_SECONDS", "600")),
        default_target_metric=env("DEFAULT_TARGET_METRIC", "SI_QTY").strip().upper(),
        ask_target_measure=_bool(env("ASK_TARGET_MEASURE"), True),
        distributor_woi_floor_weeks=float(env("DISTRIBUTOR_WOI_FLOOR_WEEKS", env("CUSTOMER_WOI_FLOOR_WEEKS", "6"))),
        default_max_mix_shift_pct=float(env("DEFAULT_MAX_MIX_SHIFT_PCT", "30")),
        query_row_limit=int(env("QUERY_ROW_LIMIT", "500")),
        query_timeout_seconds=float(env("QUERY_TIMEOUT_SECONDS", "10")),
        default_user_id=env("DEFAULT_USER_ID", "user_01").strip(),
        cors_allow_origins=tuple(o.strip() for o in env("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()),
        optimizer_payload_dir=_payload_dir(database_url, env("OPTIMIZER_PAYLOAD_DIR", "").strip()),
    )

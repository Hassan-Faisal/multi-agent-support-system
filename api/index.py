"""Vercel Python ASGI entrypoint for Nimbus Help (Multi-Agent Support System).

Runs the FastAPI backend alongside the statically built React SPA (frontend/dist),
pre-configured for free-tier Gemini + Neon Postgres with automatic idempotent
first-run migrations, demo seeding, and knowledge-base indexing.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
SRC_DIR = BACKEND_DIR / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Free-tier defaults for Vercel + Neon + Gemini (any env var set in Vercel overrides these)
os.environ.setdefault("SUPPORT_ENV", "prod")
os.environ.setdefault("SUPPORT_LLM_MODEL", "google_genai:gemini-2.5-flash")
os.environ.setdefault("SUPPORT_TRIAGE_MODEL", "google_genai:gemini-2.5-flash-lite")
os.environ.setdefault("SUPPORT_EMBEDDING_PROVIDER", "gemini")
os.environ.setdefault("SUPPORT_EMBEDDING_MODEL", "gemini-embedding-001")
os.environ.setdefault("SUPPORT_ENABLE_DEMO_ACCOUNTS", "true")
os.environ.setdefault("SUPPORT_RATE_LIMIT_PER_MINUTE", "6")
os.environ.setdefault("SUPPORT_DB_POOL_SIZE", "2")
os.environ.setdefault("SUPPORT_KB_DIR", str(BACKEND_DIR / "knowledge_base"))
os.environ.setdefault("SUPPORT_LOG_JSON", "true")

from fastapi import Request, Response  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from support.api.chat import ChatRunner  # noqa: E402
from support.api.container import build_container  # noqa: E402
from support.db.models import Customer, KbDocument  # noqa: E402
from support.db.seed import seed  # noqa: E402
from support.db.session import unit_of_work  # noqa: E402
from support.main import create_app  # noqa: E402
from support.rag.documents import load_directory  # noqa: E402
from support.rag.embeddings import build_embedder  # noqa: E402
from support.rag.ingest import ingest  # noqa: E402
from support.settings import get_settings  # noqa: E402

app = create_app()

_bootstrap_lock = asyncio.Lock()
_bootstrapped = False


def _run_alembic_upgrade() -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "head")


async def _ensure_bootstrapped() -> None:
    global _bootstrapped
    if _bootstrapped:
        return
    async with _bootstrap_lock:
        if _bootstrapped:
            return
        if not hasattr(app.state, "container"):
            container = await build_container(get_settings())
            app.state.container = container
            app.state.chat_runner = ChatRunner(container)
        container = app.state.container
        settings = container.settings
        needs_migrations = False
        has_customers = False
        has_kb = False

        try:
            async with unit_of_work(container.sessions) as session:
                has_customers = bool((await session.scalar(select(func.count()).select_from(Customer))) or 0)
                has_kb = bool((await session.scalar(select(func.count()).select_from(KbDocument))) or 0)
        except Exception:
            needs_migrations = True

        if needs_migrations:
            await asyncio.to_thread(_run_alembic_upgrade)

        if needs_migrations or not has_customers:
            async with unit_of_work(container.sessions) as session:
                await seed(session)

        if needs_migrations or not has_kb:
            docs = load_directory(Path(settings.kb_dir))
            embedder = build_embedder(settings)
            await ingest(container.sessions, embedder, docs, settings)

        _bootstrapped = True


@app.middleware("http")
async def _vercel_bootstrap_middleware(request: Request, call_next: Any) -> Response:
    if request.url.path != "/healthz":
        await _ensure_bootstrapped()
    return await call_next(request)

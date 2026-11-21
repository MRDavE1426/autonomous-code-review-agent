"""FastAPI application entry point."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import reviews, webhooks
from app.config.settings import ConfigurationError, configure_logging, get_settings
from app.graph.workflow import get_workflow, reset_workflow
from app.services.review_service import resume_interrupted_reviews

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging()
    missing = settings.missing_required()
    if missing:
        raise ConfigurationError(
            "Missing required environment variables: "
            + ", ".join(missing)
            + " (copy .env.example to .env and fill them in)"
        )
    get_workflow()  # opens SQLite + creates checkpoint tables
    threading.Thread(target=resume_interrupted_reviews, daemon=True).start()
    logger.info(
        "Application started (model=%s, sandbox=%s)", settings.openai_model, settings.sandbox_mode
    )
    yield
    reset_workflow()


app = FastAPI(
    title="Autonomous Code Review & Refactoring Agent",
    description="LangGraph agent that reviews GitHub pull requests, proposes "
    "refactors, waits for human approval and commits approved changes.",
    version="1.0.0",
    lifespan=lifespan,
)
app.include_router(webhooks.router)
app.include_router(reviews.router)


@app.get("/health", tags=["system"], summary="Health check")
def health() -> dict:
    settings = get_settings()
    return {
        "status": "ok",
        "config_valid": not settings.missing_required(),
        "model": settings.openai_model,
        "sandbox_mode": settings.sandbox_mode,
    }

"""FastAPI application entry point."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from app.api import reviews, webhooks
from app.api.webhooks import WebhookPayload
from app.config.settings import ConfigurationError, configure_logging, get_settings
from app.graph.workflow import get_workflow, reset_workflow
from app.services.review_service import resume_interrupted_reviews
from app.tools.linter_tool import isolation_degraded, isolation_mode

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
    problems = settings.startup_problems()
    if problems:
        raise ConfigurationError("Insecure configuration: " + "; ".join(problems))
    if not settings.auth_configured():
        logger.warning(
            "Review API is UNAUTHENTICATED (no REVIEW_API_KEYS/REVIEW_API_TOKEN): anyone who can "
            "reach it can read drafts and approve writes. Development use only."
        )
    if settings.sandbox_mode == "local" and isolation_degraded():
        logger.warning(
            "Sandbox runs WITHOUT a network namespace (local(rlimits-only)). "
            "Use SANDBOX_MODE=docker or set SANDBOX_REQUIRE_ISOLATION=true to refuse "
            "untrusted source in this state."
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
        "sandbox_isolation": isolation_mode(),
        "sandbox_isolation_degraded": isolation_degraded(),
        "auth_configured": settings.auth_configured(),
    }


def custom_openapi() -> dict:
    """Document the webhook request body (it is read raw so the HMAC can be verified first)."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title, version=app.version, description=app.description, routes=app.routes
    )
    body_schema = WebhookPayload.model_json_schema(ref_template="#/components/schemas/{model}")
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    for name, definition in body_schema.pop("$defs", {}).items():
        components[name] = definition
    components["WebhookPayload"] = body_schema
    operation = schema["paths"]["/api/webhooks/github"]["post"]
    operation["requestBody"] = {
        "required": True,
        "description": "Raw JSON body; must be signed with X-Hub-Signature-256 (HMAC-SHA256).",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/WebhookPayload"},
                "examples": {
                    "pull_request_event": {
                        "summary": "Full GitHub pull_request event (abridged)",
                        "value": {
                            "action": "opened",
                            "number": 7,
                            "pull_request": {
                                "html_url": "https://github.com/OWNER/REPO/pull/7",
                                "head": {"ref": "feature/bad-code"},
                            },
                            "repository": {"html_url": "https://github.com/OWNER/REPO"},
                        },
                    },
                    "repository_and_branch": {
                        "summary": "Minimal form from the brief",
                        "value": {
                            "repository": "https://github.com/OWNER/REPO",
                            "branch": "feature/bad-code",
                        },
                    },
                },
            }
        },
    }
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]

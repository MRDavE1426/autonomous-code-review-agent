"""POST /api/webhooks/github - GitHub pull_request webhook receiver."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, status
from pydantic import BaseModel

from app.config.settings import get_settings
from app.services.github_service import InvalidPullRequestURL, parse_github_url
from app.services.review_service import create_review, run_review

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

HANDLED_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}


class WebhookResponse(BaseModel):
    thread_id: Optional[str] = None
    status: str
    message: str = ""


def verify_signature(secret: str, body: bytes, signature_header: Optional[str]) -> bool:
    """Constant-time check of GitHub's X-Hub-Signature-256 header."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _extract_pr_url(payload: Dict[str, Any]) -> str:
    pr = payload.get("pull_request") or {}
    url = pr.get("html_url")
    if url:
        return url
    repo_url = (payload.get("repository") or {}).get("html_url", "")
    number = payload.get("number") or pr.get("number")
    if repo_url and number:
        return f"{repo_url.rstrip('/')}/pull/{number}"
    return ""


@router.post(
    "/github",
    response_model=WebhookResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Receive GitHub pull_request events and start a review thread",
)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: Optional[str] = Header(default=None),
    x_github_event: Optional[str] = Header(default=None),
) -> WebhookResponse:
    settings = get_settings()
    body = await request.body()
    if not verify_signature(settings.github_webhook_secret, body, x_hub_signature_256):
        logger.warning("Rejected webhook with invalid signature")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook signature")

    if x_github_event == "ping":
        return WebhookResponse(status="pong", message="Webhook configured correctly")
    if x_github_event != "pull_request":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Unsupported event type: {x_github_event!r}"
        )
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid JSON payload: {exc}")

    action = payload.get("action")
    if action not in HANDLED_ACTIONS:
        return WebhookResponse(status="ignored", message=f"Action {action!r} is not handled")
    sender = (payload.get("sender") or {}).get("login", "")
    if settings.agent_bot_login and sender == settings.agent_bot_login:
        return WebhookResponse(status="ignored", message="Event caused by the agent itself")

    pr_url = _extract_pr_url(payload)
    try:
        ref = parse_github_url(pr_url)
    except InvalidPullRequestURL:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Payload does not contain a valid pull request URL",
        )
    thread_id = create_review(ref.owner, ref.repo, ref.number, pr_url)
    background_tasks.add_task(run_review, thread_id)  # keep the webhook response fast
    logger.info("Webhook accepted: %s/%s#%s -> %s", ref.owner, ref.repo, ref.number, thread_id)
    return WebhookResponse(thread_id=thread_id, status="queued", message="Review started")
